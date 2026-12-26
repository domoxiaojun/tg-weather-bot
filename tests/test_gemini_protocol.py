"""Gemini native HTTP/SSE contracts, including incomplete output and cleanup."""
import os

_ = os.environ.setdefault("BOT_TOKEN", "123:test-token")
_ = os.environ.setdefault("QWEATHER_API_KEY", "test-key")

import asyncio
import json
import unittest
from types import SimpleNamespace
from collections.abc import AsyncIterator
from typing import cast, final, override
from unittest.mock import patch

import httpx

from domain.payloads import ObjectMap, as_object, decode_json
from core.config import Settings
from services.llm import GeminiProvider, GeminiSdkAsyncClient, LLMService, ReportGenerationError
from tests.support import FakeRedis, override_settings, sample_weather
from utils.cache import CacheManager


def chunk(text: str = "", reason: str | None = None) -> ObjectMap:
    candidate: ObjectMap = {"index": 0, "content": {"parts": [{"text": text}]}}
    if reason:
        candidate["finishReason"] = reason
    return {"candidates": [candidate]}


@final
class GeminiStream(httpx.AsyncByteStream):
    def __init__(self, events: list[ObjectMap], *, hold: bool = False, raw: bytes | None = None) -> None:
        self.body = raw if raw is not None else b"".join(
            f"data: {json.dumps(event, ensure_ascii=False)}\r\n\r\n".encode() for event in events
        )
        self.hold = hold
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = False

    @override
    async def __aiter__(self) -> AsyncIterator[bytes]:
        # Split even multi-byte UTF-8 and CRLF boundaries across network reads.
        for offset in range(0, len(self.body), 7):
            yield self.body[offset:offset + 7]
        self.started.set()
        if self.hold:
            _ = await self.release.wait()

    @override
    async def aclose(self) -> None:
        self.closed = True


async def streaming_provider(stream: GeminiStream, status: int = 200) -> GeminiProvider:
    provider = GeminiProvider("test-key", api_mode="generate_content")
    if provider.client is not None:
        await provider.client.aclose()
    provider.client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _request: httpx.Response(status, headers={"content-type": "text/event-stream"}, stream=stream)
    ))
    return provider


class GeminiProtocolTests(unittest.IsolatedAsyncioTestCase):
    def test_gemini_api_base_rejects_inline_comment(self) -> None:
        with self.assertRaisesRegex(ValueError, "must not contain spaces"):
            _ = Settings.model_validate({"gemini_api_base": "https://generativelanguage.googleapis.com (注意不要带说明)"})

    async def test_interactions_sdk_non_streaming_and_streaming(self) -> None:
        class FakeInteractions:
            def __init__(self) -> None:
                self.kwargs: dict[str, object] = {}

            async def create(self, **kwargs: object) -> object:
                self.kwargs = kwargs
                if kwargs.get("stream"):
                    async def events() -> AsyncIterator[object]:
                        yield SimpleNamespace(event_type="step.delta", delta=SimpleNamespace(type="text", text="今天"))
                        yield SimpleNamespace(event_type="step.delta", delta=SimpleNamespace(type="thought", text="内部"))
                        yield SimpleNamespace(event_type="interaction.completed", interaction=SimpleNamespace(status="completed"))
                    return events()
                return SimpleNamespace(status="completed", output_text="今天晴朗。")

        provider = GeminiProvider("test-key", api_mode="interactions")
        self.assertIsNone(provider.client)
        fake_interactions = FakeInteractions()
        provider.sdk_client = cast(GeminiSdkAsyncClient, cast(object, SimpleNamespace(interactions=fake_interactions, aclose=lambda: asyncio.sleep(0))))
        self.assertEqual(await provider.generate_report("系统", "天气"), "今天晴朗。")
        self.assertEqual(
            [part async for part in provider.generate_report_stream("系统", "天气")],
            ["今天"],
        )
        self.assertEqual(fake_interactions.kwargs["store"], False)
        self.assertEqual(fake_interactions.kwargs["automatic_continuation"], False)

    async def test_interactions_sdk_incomplete_stream_is_rejected(self) -> None:
        class FakeInteractions:
            async def create(self, **kwargs: object) -> object:
                _ = kwargs
                async def events() -> AsyncIterator[object]:
                    yield SimpleNamespace(event_type="step.delta", delta=SimpleNamespace(type="text", text="部分"))
                    yield SimpleNamespace(event_type="interaction.completed", interaction=SimpleNamespace(status="incomplete"))
                return events()

        provider = GeminiProvider("test-key", api_mode="interactions")
        provider.sdk_client = cast(GeminiSdkAsyncClient, cast(object, SimpleNamespace(interactions=FakeInteractions(), aclose=lambda: asyncio.sleep(0))))
        with self.assertRaisesRegex(ReportGenerationError, "report_incomplete"):
            _ = [part async for part in provider.generate_report_stream("系统", "天气")]

    async def test_argon_report_uses_native_protocol_in_both_modes(self) -> None:
        for streaming in (False, True):
            with self.subTest(streaming=streaming), override_settings(
                llm_provider="gemini", gemini_api_key="test-key", gemini_api_base=None,
                gemini_api_mode="generate_content",
                gemini_api_version="v1beta",
                gemini_model="gemini-4-argon", llm_streaming=streaming, llm_report_cache_ttl_seconds=0,
            ):
                service = LLMService()
                provider = service.provider
                assert isinstance(provider, GeminiProvider)
                if provider.client is not None:
                    await provider.client.aclose()
                requests: list[httpx.Request] = []

                def respond(request: httpx.Request) -> httpx.Response:
                    requests.append(request)
                    method = "streamGenerateContent" if streaming else "generateContent"
                    self.assertEqual(request.url.path, f"/v1beta/models/gemini-4-argon:{method}")
                    payload = as_object(decode_json(request.content))
                    self.assertIn("systemInstruction", payload)
                    self.assertIn("contents", payload)
                    # No unsupported thinkingBudget/MINIMAL, sampling parameters,
                    # explicit cachedContent or candidateCount are sent to Argon.
                    generation = as_object(payload.get("generationConfig"))
                    thinking = as_object(generation.get("thinkingConfig"))
                    self.assertNotIn("thinkingBudget", thinking)
                    self.assertNotEqual(thinking.get("thinkingLevel"), "MINIMAL")
                    for field in ("candidateCount", "frequencyPenalty", "presencePenalty"):
                        self.assertNotIn(field, generation)
                    self.assertNotIn("cachedContent", payload)
                    if streaming:
                        return httpx.Response(200, stream=GeminiStream([chunk("🌤 今天晴朗。", "STOP")]))
                    return httpx.Response(200, json=chunk("🌤 今天晴朗。", "STOP"))

                provider.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
                try:
                    result = await service.generate_weather_report_result(sample_weather())
                    self.assertTrue(result.available)
                    self.assertIn("今天晴朗", result.text or "")
                    self.assertIn("gemini-4-argon", result.text or "")
                    self.assertEqual(len(requests), 1)
                finally:
                    await service.aclose()

    async def test_native_request_auth_system_instruction_and_gateway_paths(self) -> None:
        for base, prefix in (
            (None, "https://generativelanguage.googleapis.com/v1beta"),
            ("https://gateway.example/gemini/", "https://gateway.example/gemini/v1beta"),
            ("https://gateway.example/v1beta/", "https://gateway.example/v1beta"),
            ("https://gateway.example/v1", "https://gateway.example/v1"),
        ):
            for streaming in (False, True):
                with self.subTest(base=base, streaming=streaming):
                    provider = GeminiProvider("test-key", base_url=base, model="models/test-model", api_mode="generate_content")
                    if provider.client is not None:
                        await provider.client.aclose()

                    def respond(request: httpx.Request) -> httpx.Response:
                        method = "streamGenerateContent" if streaming else "generateContent"
                        self.assertEqual(str(request.url).split("?")[0], f"{prefix}/models/test-model:{method}")
                        self.assertEqual(request.headers["x-goog-api-key"], "test-key")
                        self.assertNotIn("key", request.url.params)
                        self.assertEqual(request.url.params.get("alt"), "sse" if streaming else None)
                        payload = as_object(decode_json(request.content))
                        self.assertEqual(payload["systemInstruction"], {"parts": [{"text": "系统指令"}]})
                        self.assertEqual(payload["contents"], [{"role": "user", "parts": [{"text": "天气数据"}]}])
                        if streaming:
                            return httpx.Response(200, stream=GeminiStream([chunk("天气正文", "STOP")]))
                        return httpx.Response(200, json=chunk("天气正文", "STOP"))

                    provider.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
                    try:
                        result = ("".join([part async for part in provider.generate_report_stream("系统指令", "天气数据")])
                                  if streaming else await provider.generate_report("系统指令", "天气数据"))
                        self.assertEqual(result, "天气正文")
                    finally:
                        await provider.aclose()

    async def test_stream_emits_only_body_and_waits_for_stop(self) -> None:
        thought: ObjectMap = {"candidates": [{"content": {"parts": [{"text": "内部思考", "thought": True}]}}]}
        stream = GeminiStream([thought, chunk("今天"), chunk("多云。", "STOP"), {"usageMetadata": {"totalTokenCount": 5}}])
        provider = await streaming_provider(stream)
        try:
            self.assertEqual([part async for part in provider.generate_report_stream("s", "u")], ["今天", "多云。"])
            self.assertTrue(stream.closed)
        finally:
            await provider.aclose()

    async def test_sse_comments_multiline_json_and_done(self) -> None:
        body = b': ping\n\nevent: message\ndata: {"candidates":\ndata: [{"finishReason":"STOP","content":{"parts":[{"text":"ok"}]}}]}\n\ndata: [DONE]\n\n'
        stream = GeminiStream([], raw=body)
        provider = await streaming_provider(stream)
        try:
            self.assertEqual([part async for part in provider.generate_report_stream("s", "u")], ["ok"])
        finally:
            await provider.aclose()

    async def test_incomplete_blocked_and_error_streams_are_never_cached(self) -> None:
        cases: list[tuple[list[ObjectMap], str]] = [
            ([chunk("部分正文")], "report_incomplete"),
            ([chunk("部分正文", "MAX_TOKENS")], "report_incomplete"),
            ([chunk("部分正文", "SAFETY")], "report_incomplete"),
            ([{"promptFeedback": {"blockReason": "SAFETY"}}], "report_incomplete"),
            ([chunk("正文"), {"error": {"message": "upstream failed"}}], "report_failed"),
            ([chunk("", "STOP")], "report_empty"),
        ]
        for events, expected in cases:
            with self.subTest(expected=expected, events=events):
                stream = GeminiStream(events)
                provider = await streaming_provider(stream)
                service = LLMService(provider)
                cache = CacheManager()
                redis = FakeRedis()
                cache.redis = redis
                try:
                    with patch("utils.cache.cache", cache), override_settings(llm_streaming=True, llm_report_cache_ttl_seconds=60):
                        result = await service.generate_weather_report_result(sample_weather())
                    self.assertFalse(result.available)
                    self.assertEqual(result.error, expected)
                    self.assertFalse(redis.values)
                    self.assertTrue(stream.closed)
                finally:
                    await service.aclose()
                    await cache.close()

    async def test_timeout_and_cancellation_close_network_stream(self) -> None:
        for cancel in (False, True):
            stream = GeminiStream([chunk("部分正文")], hold=True)
            provider = await streaming_provider(stream)

            async def collect() -> None:
                _ = [part async for part in provider.generate_report_stream("s", "u")]

            try:
                if cancel:
                    task = asyncio.create_task(collect())
                    _ = await stream.started.wait()
                    _ = task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                else:
                    with self.assertRaises(TimeoutError):
                        await asyncio.wait_for(collect(), timeout=0.03)
                self.assertTrue(stream.closed)
            finally:
                await provider.aclose()

    async def test_truncated_event_and_done_without_stop_fail(self) -> None:
        for body in (b'data: {"candidates":[{"finishReason":"STOP"}]}', b'data: [DONE]\n\n'):
            provider = await streaming_provider(GeminiStream([], raw=body))
            try:
                with self.assertRaises(ReportGenerationError):
                    _ = [part async for part in provider.generate_report_stream("s", "u")]
            finally:
                await provider.aclose()

    async def test_http_error_does_not_include_provider_body(self) -> None:
        for streaming in (False, True):
            provider = await streaming_provider(GeminiStream([], raw=b'upstream echoed test-key'), status=403)
            try:
                with self.assertRaisesRegex(ReportGenerationError, "^report_failed$"):
                    if streaming:
                        _ = [part async for part in provider.generate_report_stream("s", "u")]
                    else:
                        _ = await provider.generate_report("s", "u")
            finally:
                await provider.aclose()

    async def test_settings_select_native_gemini(self) -> None:
        with override_settings(llm_provider="gemini", gemini_api_key="test-key", gemini_api_base="https://gateway.example/v1beta", gemini_model="models/test-model"):
            service = LLMService()
        try:
            self.assertIsInstance(service.provider, GeminiProvider)
            self.assertIsNotNone(service.provider)
            assert service.provider is not None
            self.assertEqual(service.provider.model, "test-model")
        finally:
            await service.aclose()
