"""Authenticated Streamable HTTP listener owned by the bot's event loop."""
import asyncio
import hashlib
import hmac
import re
import socket
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import cast, final, override
from urllib.parse import urlsplit

import uvicorn
from loguru import logger
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from core.config import settings
from domain.payloads import decode_json, is_object
from services.external_api import ExternalWeatherApi
from services.fusion import WeatherFusionService
from services.mcp_tools import build_mcp


def load_digests(path: Path) -> frozenset[str]:
    values = decode_json(path.read_text(encoding="utf-8"))
    if not is_object(values) or not values:
        raise ValueError("MCP token file must be a nonempty JSON object")
    digests: set[str] = set()
    for label, digest in values.items():
        if not label.strip() or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("MCP token file requires labels and lowercase SHA-256 hex digests")
        digests.add(digest)
    return frozenset(digests)


@final
class BearerGate:
    def __init__(self, app: ASGIApp, digests: frozenset[str], origin: str):
        self.app = app
        self.digests = digests
        self.origin = origin

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            auth = headers.getlist("authorization")
            scheme, _, token = auth[0].partition(" ") if len(auth) == 1 else ("", "", "")
            digest = hashlib.sha256(token.encode()).hexdigest()
            if scheme.lower() != "bearer" or not token or not any(hmac.compare_digest(digest, d) for d in self.digests):
                await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
                return
            origins = headers.getlist("origin")
            if origins and origins != [self.origin]:
                await Response(status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


class EmbeddedServer(uvicorn.Server):
    @override
    @contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        # PTB owns the process signals and invokes our shutdown hook.
        yield


@final
class WeatherMCPListener:
    def __init__(self, api: ExternalWeatherApi, weather: WeatherFusionService):
        self.api = api
        self.weather = weather
        self.server: EmbeddedServer | None = None
        self.task: asyncio.Task[None] | None = None
        self.port: int | None = None

    async def start(self) -> None:
        if not settings.weather_mcp_enabled or self.task is not None:
            return
        origin = settings.weather_mcp_public_origin
        digests = load_digests(Path(settings.weather_mcp_tokens_file))
        security = TransportSecuritySettings(allowed_hosts=[urlsplit(origin).netloc], allowed_origins=[origin])
        app = build_mcp(self.api, self.weather).streamable_http_app(
            json_response=True, stateless_http=True, transport_security=security, max_request_body_size=64 * 1024,
        )
        config = uvicorn.Config(BearerGate(app, digests, origin), log_config=None, access_log=False,
                                proxy_headers=False, ws="none", lifespan="on", timeout_graceful_shutdown=5)
        server = EmbeddedServer(config)
        host = settings.weather_mcp_host
        # Bind before launching Uvicorn: a busy port must raise to our caller,
        # not invoke its standalone CLI's sys.exit() in a background task.
        sock = socket.create_server((host, settings.weather_mcp_port), family=socket.AF_INET6 if ":" in host else socket.AF_INET)
        task = asyncio.create_task(server.serve(sockets=[sock]), name="weather-mcp-listener")
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("MCP ASGI startup failed")
                    await asyncio.sleep(0.01)
        except BaseException:
            server.should_exit = True
            _ = task.cancel()
            _ = await asyncio.gather(task, return_exceptions=True)
            sock.close()
            raise
        self.server, self.task = server, task
        self.port = cast(tuple[str, int], sock.getsockname())[1]
        logger.info("Weather MCP listening on {}:{}", host, self.port)

    async def stop(self) -> None:
        if self.server is not None and self.task is not None:
            self.server.should_exit = True
            await self.task
            self.server = self.task = self.port = None
