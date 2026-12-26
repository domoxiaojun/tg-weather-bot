"""Authenticated Streamable HTTP listener owned by the bot's event loop."""
import asyncio
import hashlib
import hmac
import re
import socket
import time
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

_AUTH_FAIL_WINDOW_SECONDS = 60.0
_AUTH_FAIL_MAX_PER_WINDOW = 20


def load_labeled_digests(path: Path) -> dict[str, str]:
    """Load lowercase SHA-256 token digests mapped to sanitized caller labels."""
    values = decode_json(path.read_text(encoding="utf-8"))
    if not is_object(values) or not values:
        raise ValueError("MCP token file must be a nonempty JSON object")
    digests: dict[str, str] = {}
    for label, digest in values.items():
        clean_label = label.strip()
        if not clean_label or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("MCP token file requires labels and lowercase SHA-256 hex digests")
        digests[digest] = clean_label
    return digests


def load_digests(path: Path) -> frozenset[str]:
    return frozenset(load_labeled_digests(path).keys())


def _normalize_origin(value: str) -> str:
    parsed = urlsplit(value.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    default_port = (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
    netloc = host if port is None or default_port else f"{host}:{port}"
    return f"{scheme}://{netloc}" if scheme and host else value.strip().lower()


@final
class BearerGate:
    def __init__(self, app: ASGIApp, digests: dict[str, str] | frozenset[str], origin: str, *, tokens_path: Path | None = None):
        self.app = app
        self.digests: dict[str, str] = (
            dict(digests) if isinstance(digests, dict) else {d: "token" for d in digests}
        )
        self.origin = _normalize_origin(origin)
        self.tokens_path = tokens_path
        self._tokens_mtime: float | None = None
        if tokens_path is not None:
            try:
                self._tokens_mtime = tokens_path.stat().st_mtime
            except OSError:
                self._tokens_mtime = None
        self._auth_failures: dict[str, list[float]] = {}

    def _maybe_reload_tokens(self) -> None:
        if self.tokens_path is None:
            return
        try:
            mtime = self.tokens_path.stat().st_mtime
        except OSError:
            return
        if self._tokens_mtime is not None and mtime == self._tokens_mtime:
            return
        try:
            reloaded = load_labeled_digests(self.tokens_path)
        except Exception as error:
            logger.warning("Failed to hot-reload MCP tokens (keeping previous set): {}", type(error).__name__)
            return
        self.digests = reloaded
        self._tokens_mtime = mtime
        logger.info("Hot-reloaded {} MCP token(s)", len(reloaded))

    def _is_auth_rate_limited(self, client_key: str) -> bool:
        now = time.monotonic()
        cutoff = now - _AUTH_FAIL_WINDOW_SECONDS
        recent = [ts for ts in self._auth_failures.get(client_key, []) if ts > cutoff]
        if recent:
            self._auth_failures[client_key] = recent
        else:
            _ = self._auth_failures.pop(client_key, None)
        return len(recent) >= _AUTH_FAIL_MAX_PER_WINDOW

    def _record_auth_failure(self, client_key: str) -> None:
        now = time.monotonic()
        cutoff = now - _AUTH_FAIL_WINDOW_SECONDS
        recent = [ts for ts in self._auth_failures.get(client_key, []) if ts > cutoff]
        recent.append(now)
        self._auth_failures[client_key] = recent
        if len(self._auth_failures) > 512:
            oldest = next(iter(self._auth_failures))
            _ = self._auth_failures.pop(oldest, None)

    def _match_caller(self, token: str) -> str | None:
        digest = hashlib.sha256(token.encode()).hexdigest()
        matched: str | None = None
        for expected, label in self.digests.items():
            if hmac.compare_digest(digest, expected):
                matched = label
        return matched

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            self._maybe_reload_tokens()
            client = cast(object, scope.get("client"))
            client_key = (
                str(cast(tuple[object, ...], client)[0])
                if isinstance(client, tuple) and client
                else "unknown"
            )
            if self._is_auth_rate_limited(client_key):
                logger.warning("MCP auth rate-limited client={}", client_key)
                await Response(status_code=429)(scope, receive, send)
                return
            headers = Headers(scope=scope)
            auth = headers.getlist("authorization")
            scheme, _, token = auth[0].partition(" ") if len(auth) == 1 else ("", "", "")
            caller = self._match_caller(token) if scheme.lower() == "bearer" and token else None
            if caller is None:
                self._record_auth_failure(client_key)
                logger.warning("MCP auth rejected (401) client={}", client_key)
                await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
                return
            origins = headers.getlist("origin")
            if origins and [_normalize_origin(item) for item in origins] != [self.origin]:
                logger.warning("MCP origin rejected (403) caller={} client={}", caller, client_key)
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
        tokens_path = Path(settings.weather_mcp_tokens_file)
        digests = load_labeled_digests(tokens_path)
        security = TransportSecuritySettings(allowed_hosts=[urlsplit(origin).netloc], allowed_origins=[origin])
        app = build_mcp(self.api, self.weather).streamable_http_app(
            json_response=True, stateless_http=True, transport_security=security, max_request_body_size=64 * 1024,
        )
        config = uvicorn.Config(
            BearerGate(app, digests, origin, tokens_path=tokens_path),
            log_config=None,
            access_log=False,
            proxy_headers=False,
            ws="none",
            lifespan="on",
            limit_concurrency=settings.weather_mcp_max_connections,
            timeout_graceful_shutdown=5,
        )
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
            server, task = self.server, self.task
            self.server = self.task = self.port = None
            server.should_exit = True
            try:
                await asyncio.wait_for(task, timeout=6.0)
            except asyncio.TimeoutError:
                _ = task.cancel()
                _ = await asyncio.gather(task, return_exceptions=True)
            except Exception as error:
                logger.warning("Weather MCP listener shutdown error: {}", type(error).__name__)
